"""
ProjectBuilder composer for the ``ecology-app`` reference example.

Real-project location
---------------------
In a production project registered with Winnow, this file belongs at::

    app/registry/projects/ecology_app.py

Placing a ``ProjectBuilder`` subclass there causes ``app/bootstrap.py`` to
auto-discover and load it on startup (and auto-provision a ``projects`` DB row
if none exists). Keeping this example under ``examples/ecology_app/`` prevents
it from polluting production startup while ``app/tests/api/test_multi_entity.py``
still exercises it end-to-end.
"""
from __future__ import annotations

from app.governance.base import GovernancePolicy, GovernanceTier
from app.registry.base import ProjectBuilder
from app.registry.manager import EntityConfig, ProjectRegistryEntry
from app.schemas.results import RoleConfig, ThresholdConfig
from app.scoring.common.trust_advisor import TrustAdvisor, TrustAdvisorConfig
from app.scoring.common.trust_level import TrustLevelRule
from app.scoring.pipeline import ScoringPipeline
from examples.ecology_app.rules import (
    PhotoEvidenceRule,
    SightingDetailRule,
    TrackClarityRule,
)
from examples.ecology_app.schemas import SightingPayload, TrackPayload


class EcologyProjectBuilder(ProjectBuilder):
    """Composes the multi-entity ``ecology-app`` configuration."""

    @property
    def slug(self) -> str:
        return "ecology-app"

    def build(self) -> ProjectRegistryEntry:
        trust_mid = 50
        trust_max = 100
        blocked = ["guest", "banned"]

        # Project-wide TrustAdvisor (one trust scale per client user)
        trust_advisor = TrustAdvisor(
            TrustAdvisorConfig(
                reward_per_approval=2,
                penalty_per_rejection=4,
                streak_bonus=2,
                streak_threshold=3,
                max_trust=trust_max,
            )
        )

        # ── Entity 1: sighting (community + expert review) ───────────────────
        sighting_pipeline = ScoringPipeline(
            [
                SightingDetailRule(weight=0.45, ideal_duration_seconds=60),
                PhotoEvidenceRule(weight=0.25, target_photos=2),
                TrustLevelRule(
                    weight=0.30,
                    trust_level_mid=trust_mid,
                    trust_level_max=trust_max,
                ),
            ]
        )
        sighting_thresholds = ThresholdConfig(auto_approve_min=85, manual_review_min=20)
        sighting_governance = GovernancePolicy(
            tiers=[
                GovernanceTier(
                    confidence_threshold=50.0,
                    review_tier="community_review",
                    vote_threshold=2,
                    role_configs={
                        "expert": RoleConfig(weight=2, min_trust=0),
                        "citizen": RoleConfig(weight=1, min_trust=30),
                    },
                    default_config=RoleConfig(weight=1, min_trust=30),
                    blocked_roles=blocked,
                ),
                GovernanceTier(
                    confidence_threshold=0.0,
                    review_tier="expert_review",
                    vote_threshold=2,
                    role_configs={"expert": RoleConfig(weight=2, min_trust=40)},
                    blocked_roles=blocked,
                ),
            ]
        )

        # ── Entity 2: track (stricter, expert-only verification) ─────────────
        track_pipeline = ScoringPipeline(
            [
                TrackClarityRule(
                    weight=0.50,
                    scale_bonus=0.30,
                    substrate_scores={
                        "mud": 0.70,
                        "snow": 0.65,
                        "sand": 0.50,
                        "soil": 0.45,
                    },
                ),
                PhotoEvidenceRule(weight=0.30, target_photos=3),
                TrustLevelRule(
                    weight=0.20,
                    trust_level_mid=trust_mid,
                    trust_level_max=trust_max,
                ),
            ]
        )
        track_thresholds = ThresholdConfig(auto_approve_min=90, manual_review_min=25)
        track_governance = GovernancePolicy(
            tiers=[
                GovernanceTier(
                    confidence_threshold=0.0,
                    review_tier="track_expert_review",
                    vote_threshold=2,
                    role_configs={"expert": RoleConfig(weight=2, min_trust=50)},
                    # No default_config — citizens cannot review tracks
                    blocked_roles=blocked,
                ),
            ]
        )

        return ProjectRegistryEntry(
            entities={
                "sighting": EntityConfig(
                    payload_schema=SightingPayload,
                    pipeline=sighting_pipeline,
                    thresholds=sighting_thresholds,
                    governance_policy=sighting_governance,
                ),
                "track": EntityConfig(
                    payload_schema=TrackPayload,
                    pipeline=track_pipeline,
                    thresholds=track_thresholds,
                    governance_policy=track_governance,
                ),
            },
            trust_advisor=trust_advisor,
        )
