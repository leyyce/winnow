"""
Tests for the registry layer:
  - bootstrap() auto-discovery and idempotency
  - ProjectBuilder ABC contract
  - TreeProjectBuilder.build() completeness
  - _Registry.load() / .register() / .get_config() / .registered_projects
"""
from __future__ import annotations

import pytest

from pydantic import BaseModel

from app.registry.base import ProjectBuilder
from app.registry.manager import EntityConfig, ProjectRegistryEntry, Registry, registry
from app.core.exceptions import InvalidEntityTypeError, ProjectNotFoundError
from app.registry.projects.trees import TreeProjectBuilder
from app.schemas.envelope import UserContext
from app.schemas.projects.trees import TreePayload
from app.schemas.results import RoleConfig, ThresholdConfig
from app.scoring.base import RuleResult, ScoringRule
from app.scoring.common.trust_advisor import TrustAdvisor, TrustAdvisorConfig
from app.scoring.common.trust_level import TrustLevelRule
from app.scoring.pipeline import ScoringPipeline
from app.scoring.projects.trees.height_factor import HeightFactorRule
from app.governance.base import GovernancePolicy, GovernanceTier


# ── Bootstrap ──────────────────────────────────────────────────────────────────

class TestBootstrap:
    def test_tree_app_registered_after_bootstrap(self):
        assert "tree-app" in registry.registered_projects

    def test_bootstrap_is_idempotent(self):
        # Calling bootstrap() a second time must not raise and must leave
        # tree-app still correctly registered.
        from app.bootstrap import bootstrap
        bootstrap()
        bootstrap()
        assert "tree-app" in registry.registered_projects

    def test_bootstrap_discovers_without_manual_import(self):
        # The registry must be populated purely by scanning app.registry.projects —
        # no explicit TreeProjectBuilder import in bootstrap.py itself.
        import app.bootstrap as _bs
        import inspect
        source = inspect.getsource(_bs)
        assert "TreeProjectBuilder" not in source

    def test_only_concrete_builders_loaded(self):
        # ProjectBuilder ABC itself must never appear as a registered project.
        for project_id in registry.registered_projects:
            entry = registry.get_config(project_id)
            assert isinstance(entry, ProjectRegistryEntry)


# ── ProjectBuilder ABC ─────────────────────────────────────────────────────────

class TestProjectBuilderABC:
    def test_cannot_instantiate_abstract_base(self):
        with pytest.raises(TypeError):
            ProjectBuilder()  # type: ignore[abstract]

    def test_concrete_subclass_must_implement_project_id(self):
        class MissingId(ProjectBuilder):
            def build(self) -> ProjectRegistryEntry:  # type: ignore[override]
                ...

        with pytest.raises(TypeError):
            MissingId()  # type: ignore[abstract]

    def test_concrete_subclass_must_implement_build(self):
        class MissingBuild(ProjectBuilder):
            @property
            def slug(self) -> str:
                return "missing-build"

        with pytest.raises(TypeError):
            MissingBuild()  # type: ignore[abstract]

    def test_fully_concrete_subclass_can_be_instantiated(self):
        class DummyBuilder(ProjectBuilder):
            @property
            def slug(self) -> str:
                return "dummy"

            def build(self) -> ProjectRegistryEntry:
                return registry.get_config("tree-app")  # borrow a valid entry

        builder = DummyBuilder()
        assert builder.slug == "dummy"


# ── TreeProjectBuilder ─────────────────────────────────────────────────────────

class TestTreeProjectBuilder:
    def setup_method(self):
        self.builder = TreeProjectBuilder()

    def test_slug_is_tree_app(self):
        assert self.builder.slug == "tree-app"

    def test_build_returns_registry_entry(self):
        entry = self.builder.build()
        assert isinstance(entry, ProjectRegistryEntry)

    def test_valid_entity_types_is_tree(self):
        entry = self.builder.build()
        assert entry.valid_entity_types == ["tree"]

    def test_payload_schema_is_tree_payload(self):
        entry = self.builder.build()
        assert entry.entities["tree"].payload_schema is TreePayload

    def test_pipeline_is_scoring_pipeline(self):
        entry = self.builder.build()
        assert isinstance(entry.entities["tree"].pipeline, ScoringPipeline)

    def test_pipeline_has_five_rules(self):
        entry = self.builder.build()
        assert len(entry.entities["tree"].pipeline.rules) == 5

    def test_pipeline_weights_sum_to_one(self):
        entry = self.builder.build()
        total = sum(r.weight for r in entry.entities["tree"].pipeline.rules)
        assert total == pytest.approx(1.0)

    def test_trust_advisor_is_trust_advisor(self):
        entry = self.builder.build()
        assert isinstance(entry.trust_advisor, TrustAdvisor)

    def test_governance_policy_is_tree_policy(self):
        entry = self.builder.build()
        assert isinstance(entry.entities["tree"].governance_policy, GovernancePolicy)

    def test_thresholds_auto_approve_above_manual_review(self):
        entry = self.builder.build()
        thresholds = entry.entities["tree"].thresholds
        assert thresholds.auto_approve_min >= thresholds.manual_review_min

    def test_thresholds_within_valid_range(self):
        entry = self.builder.build()
        thresholds = entry.entities["tree"].thresholds
        for value in (thresholds.auto_approve_min, thresholds.manual_review_min):
            assert 0 <= value <= 100

    def test_thresholds_are_integers(self):
        entry = self.builder.build()
        thresholds = entry.entities["tree"].thresholds
        assert isinstance(thresholds.auto_approve_min, int)
        assert isinstance(thresholds.manual_review_min, int)

    def test_build_is_deterministic(self):
        # Two calls must produce entries with identical configuration.
        entry_a = self.builder.build()
        entry_b = self.builder.build()
        tree_a = entry_a.entities["tree"]
        tree_b = entry_b.entities["tree"]
        assert tree_a.payload_schema is tree_b.payload_schema
        assert tree_a.thresholds.auto_approve_min == tree_b.thresholds.auto_approve_min
        assert tree_a.thresholds.manual_review_min == tree_b.thresholds.manual_review_min
        rule_names_a = {r.name for r in tree_a.pipeline.rules}
        rule_names_b = {r.name for r in tree_b.pipeline.rules}
        assert rule_names_a == rule_names_b


# ── EntityConfig & ProjectRegistryEntry invariants ────────────────────────────

class _BaseTestPayload(BaseModel):
    shared_value: float


class _SubTestPayload(_BaseTestPayload):
    extra: str = "ok"


class _UnrelatedPayload(BaseModel):
    other: int


class _SharedBaseRule(ScoringRule[_BaseTestPayload]):
    def __init__(self, weight: float) -> None:
        self._weight = weight

    @property
    def name(self) -> str:
        return "shared_base_rule"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[_BaseTestPayload]:
        return _BaseTestPayload

    def _evaluate(self, payload: _BaseTestPayload, context: UserContext) -> RuleResult:
        return RuleResult(rule_name=self.name, score=1.0)


def _minimal_governance(*, floor: float = 0.0) -> GovernancePolicy:
    return GovernancePolicy(
        tiers=[
            GovernanceTier(
                confidence_threshold=floor,
                review_tier="review",
                vote_threshold=1,
                role_configs={"expert": RoleConfig(weight=1, min_trust=0)},
            )
        ]
    )


def _minimal_advisor() -> TrustAdvisor:
    return TrustAdvisor(
        TrustAdvisorConfig(
            reward_per_approval=1,
            penalty_per_rejection=3,
            streak_bonus=2,
            streak_threshold=3,
            max_trust=100,
        )
    )


class TestEntityConfigInvariants:
    def test_accepts_base_model_rule_and_parent_payload_rule(self):
        cfg = EntityConfig(
            payload_schema=_SubTestPayload,
            pipeline=ScoringPipeline(
                [
                    _SharedBaseRule(weight=0.5),
                    TrustLevelRule(weight=0.5, trust_level_mid=50, trust_level_max=100),
                ]
            ),
            thresholds=ThresholdConfig(auto_approve_min=80, manual_review_min=20),
            governance_policy=_minimal_governance(),
        )
        assert cfg.payload_schema is _SubTestPayload

    def test_rejects_non_basemodel_payload_schema(self):
        with pytest.raises(TypeError, match="payload_schema"):
            EntityConfig(
                payload_schema=dict,  # type: ignore[arg-type]
                pipeline=ScoringPipeline(
                    [TrustLevelRule(weight=1.0, trust_level_mid=50, trust_level_max=100)]
                ),
                thresholds=ThresholdConfig(auto_approve_min=80, manual_review_min=20),
                governance_policy=_minimal_governance(),
            )

    def test_rejects_incompatible_rule_payload_type_at_construction(self):
        """A TreePayload rule wired to an unrelated payload must fail fast at bootstrap."""
        with pytest.raises(TypeError, match="height_factor"):
            EntityConfig(
                payload_schema=_UnrelatedPayload,
                pipeline=ScoringPipeline(
                    [
                        HeightFactorRule(weight=0.5, h_max=72.0),
                        TrustLevelRule(weight=0.5, trust_level_mid=50, trust_level_max=100),
                    ]
                ),
                thresholds=ThresholdConfig(auto_approve_min=80, manual_review_min=20),
                governance_policy=_minimal_governance(),
            )

    def test_rejects_governance_gap_below_manual_review_min(self):
        with pytest.raises(ValueError, match="Manual vote range not fully covered"):
            EntityConfig(
                payload_schema=_SubTestPayload,
                pipeline=ScoringPipeline(
                    [TrustLevelRule(weight=1.0, trust_level_mid=50, trust_level_max=100)]
                ),
                thresholds=ThresholdConfig(auto_approve_min=80, manual_review_min=20),
                governance_policy=_minimal_governance(floor=50.0),
            )

    def test_entry_rejects_empty_entities_dict(self):
        with pytest.raises(ValueError, match="non-empty"):
            ProjectRegistryEntry(entities={}, trust_advisor=_minimal_advisor())

    def test_entry_rejects_blank_entity_type_key(self):
        cfg = EntityConfig(
            payload_schema=_SubTestPayload,
            pipeline=ScoringPipeline(
                [TrustLevelRule(weight=1.0, trust_level_mid=50, trust_level_max=100)]
            ),
            thresholds=ThresholdConfig(auto_approve_min=80, manual_review_min=20),
            governance_policy=_minimal_governance(),
        )
        with pytest.raises(ValueError, match="non-empty string"):
            ProjectRegistryEntry(entities={"   ": cfg}, trust_advisor=_minimal_advisor())

    def test_entry_rejects_non_entity_config_value(self):
        with pytest.raises(TypeError, match="EntityConfig"):
            ProjectRegistryEntry(
                entities={"tree": "not-an-entity-config"},  # type: ignore[dict-item]
                trust_advisor=_minimal_advisor(),
            )

    def test_get_entity_config_raises_invalid_entity_type_error(self):
        entry = TreeProjectBuilder().build()
        with pytest.raises(InvalidEntityTypeError) as exc_info:
            entry.get_entity_config("shrub", "tree-app")
        assert exc_info.value.entity_type == "shrub"
        assert exc_info.value.project_id == "tree-app"
        assert exc_info.value.valid_types == ["tree"]


# ── _Registry ──────────────────────────────────────────────────────────────────

class TestRegistry:
    def setup_method(self):
        # Use a fresh isolated registry for unit tests to avoid side effects.
        self.reg = Registry()

    def test_empty_registry_has_no_projects(self):
        assert self.reg.registered_projects == []

    def test_load_registers_project(self):
        self.reg.load(TreeProjectBuilder())
        assert "tree-app" in self.reg.registered_projects

    def test_get_config_after_load(self):
        self.reg.load(TreeProjectBuilder())
        entry = self.reg.get_config("tree-app")
        assert isinstance(entry, ProjectRegistryEntry)

    def test_get_config_unknown_project_raises_project_not_found_error(self):
        with pytest.raises(ProjectNotFoundError, match="not registered"):
            self.reg.get_config("ghost-project")

    def test_project_not_found_error_carries_project_id(self):
        self.reg.load(TreeProjectBuilder())
        with pytest.raises(ProjectNotFoundError) as exc_info:
            self.reg.get_config("ghost")
        assert exc_info.value.project_id == "ghost"

    def test_register_low_level_method(self):
        entry = TreeProjectBuilder().build()
        self.reg.register("custom-id", entry)
        assert "custom-id" in self.reg.registered_projects
        assert self.reg.get_config("custom-id") is entry

    def test_load_overwrites_existing_entry_with_allow_overwrite(self):
        """allow_overwrite=True must silently replace the existing entry."""
        self.reg.load(TreeProjectBuilder())
        first_entry = self.reg.get_config("tree-app")
        self.reg.load(TreeProjectBuilder(), allow_overwrite=True)
        second_entry = self.reg.get_config("tree-app")
        assert isinstance(second_entry, ProjectRegistryEntry)
        assert first_entry is not second_entry  # new object built each time

    def test_load_raises_on_duplicate_without_allow_overwrite(self):
        """load() without allow_overwrite=True must raise ValueError on duplicate."""
        self.reg.load(TreeProjectBuilder())
        with pytest.raises(ValueError, match="tree-app"):
            self.reg.load(TreeProjectBuilder())

    def test_register_raises_on_duplicate_without_allow_overwrite(self):
        """register() without allow_overwrite=True must raise ValueError on duplicate."""
        entry = TreeProjectBuilder().build()
        self.reg.register("tree-app", entry)
        with pytest.raises(ValueError, match="tree-app"):
            self.reg.register("tree-app", entry)

    def test_registered_projects_returns_list(self):
        self.reg.load(TreeProjectBuilder())
        projects = self.reg.registered_projects
        assert isinstance(projects, list)
        assert "tree-app" in projects

    def test_multiple_projects_can_be_registered(self):
        class BirdBuilder(ProjectBuilder):
            @property
            def slug(self) -> str:
                return "bird-app"

            def build(self) -> ProjectRegistryEntry:
                # Re-use the tree entry for simplicity — only project_id differs.
                # Credentials are not part of the registry entry (Sprint 6.1),
                # so two projects may safely share behavioural configuration.
                return TreeProjectBuilder().build()

        self.reg.load(TreeProjectBuilder())
        self.reg.load(BirdBuilder())
        assert set(self.reg.registered_projects) == {"tree-app", "bird-app"}

    def test_duplicate_load_second_entry_replaces_first(self):
        """
        Loading the same project_id twice with allow_overwrite=True must silently
        overwrite — no error raised.  The second entry is the canonical one.

        This documents the re-registration contract used by test fixtures.
        Production bootstrap() catches ValueError and logs a warning instead.
        """
        self.reg.load(TreeProjectBuilder())
        first = self.reg.get_config("tree-app")

        self.reg.load(TreeProjectBuilder(), allow_overwrite=True)
        second = self.reg.get_config("tree-app")

        # No exception — the overwrite is intentional
        assert isinstance(second, ProjectRegistryEntry)
        # A fresh build produces a distinct object each time
        assert first is not second

    def test_registry_entry_holds_no_credentials(self):
        """
        The registry describes behaviour only (Sprint 6.1).

        Credentials and operational config live in ``projects``; keeping
        them out of the entry is what lets two projects share a builder and what
        stops secrets from being committed to source.
        """
        entry = TreeProjectBuilder().build()

        assert not hasattr(entry, "api_key")
        assert not hasattr(entry, "webhook_url")
        assert not hasattr(entry, "webhook_max_attempts")

    def test_unregister_removes_project(self):
        """unregister drops the entry so temporary test projects cannot leak."""
        self.reg.load(TreeProjectBuilder())

        self.reg.unregister("tree-app")

        assert "tree-app" not in self.reg.registered_projects

    def test_unregister_unknown_project_is_a_no_op(self):
        """Removing a project that was never registered must not raise."""
        self.reg.unregister("never-existed")

        assert self.reg.registered_projects == []

    def test_register_with_different_id_than_builder_project_id(self):
        """
        low-level register() lets callers attach an entry under any key — it is
        the caller's responsibility that key and semantic content match.
        The registry does not validate the key against any builder property.
        """
        entry = TreeProjectBuilder().build()
        self.reg.register("alias-for-trees", entry)

        assert "alias-for-trees" in self.reg.registered_projects
        assert self.reg.get_config("alias-for-trees") is entry

    def test_get_config_returns_same_object_as_registered(self):
        """get_config must return the exact same object that was registered (identity)."""
        entry = TreeProjectBuilder().build()
        self.reg.register("my-project", entry)

        assert self.reg.get_config("my-project") is entry

    def test_project_not_found_for_unregistered_id_after_other_registrations(self):
        """ProjectNotFoundError must be raised even when other projects exist."""
        self.reg.load(TreeProjectBuilder())

        with pytest.raises(ProjectNotFoundError, match="unknown-project"):
            self.reg.get_config("unknown-project")

    def test_registered_projects_is_independent_copy(self):
        """Mutating the returned list must not affect the registry's internal state."""
        self.reg.load(TreeProjectBuilder())
        projects = self.reg.registered_projects
        projects.append("injected-fake")

        # Internal state must be unchanged
        assert "injected-fake" not in self.reg.registered_projects


# ── TreeProjectBuilder governance role-weights ────────────────────────────────

class TestTreeProjectBuilderGovernance:
    """
    Verify that the tree-app registry entry carries the Sprint 5 role_configs /
    default_config / blocked_roles governance fields on every tier.
    """

    def setup_method(self):
        self.entry = TreeProjectBuilder().build()
        self.policy = self.entry.entities["tree"].governance_policy

    def test_governance_policy_has_tiers(self):
        assert len(self.policy._tiers) >= 1

    def test_all_tiers_have_positive_threshold_score(self):
        for tier in self.policy._tiers:
            assert tier.vote_threshold >= 1, (
                f"Tier '{tier.review_tier}' has invalid threshold_score={tier.vote_threshold}"
            )

    def test_all_tiers_have_role_configs_dict(self):
        for tier in self.policy._tiers:
            assert isinstance(tier.role_configs, dict), (
                f"Tier '{tier.review_tier}' role_configs is not a dict"
            )

    def test_all_role_configs_have_non_negative_weights(self):
        for tier in self.policy._tiers:
            for role, cfg in tier.role_configs.items():
                assert cfg.weight >= 0, (
                    f"Tier '{tier.review_tier}' role '{role}' weight is negative"
                )
                assert cfg.min_trust >= 0, (
                    f"Tier '{tier.review_tier}' role '{role}' min_trust is negative"
                )

    def test_all_tiers_have_valid_default_config_or_none(self):
        for tier in self.policy._tiers:
            assert not tier.default_config or tier.default_config.weight >= 0
            assert not tier.default_config or tier.default_config.min_trust >= 0

    def test_tiers_sorted_descending_by_score_threshold(self):
        thresholds = [t.confidence_threshold for t in self.policy._tiers]
        assert thresholds == sorted(thresholds, reverse=True)

    def test_expert_review_tier_excludes_citizen(self):
        """expert_review tier: citizen absent from role_configs; default_config unreachable."""
        expert_tier = next(
            (t for t in self.policy._tiers if t.review_tier == "expert_review"), None
        )
        assert expert_tier is not None, "expert_review tier not found"
        # citizen not in explicit role_configs for expert_review
        assert "citizen" not in expert_tier.role_configs

    def test_community_review_tier_expert_weight_exceeds_citizen(self):
        """In community_review, expert weight must exceed citizen weight."""
        community_tier = next(
            (t for t in self.policy._tiers if t.review_tier == "community_review"), None
        )
        assert community_tier is not None, "community_review tier not found"
        citizen_w = community_tier.role_configs.get("citizen").weight if "citizen" in community_tier.role_configs else 0
        expert_w = community_tier.role_configs.get("expert").weight if "expert" in community_tier.role_configs else 0
        assert expert_w > citizen_w, (
            f"expert weight ({expert_w}) must exceed citizen weight ({citizen_w})"
        )
