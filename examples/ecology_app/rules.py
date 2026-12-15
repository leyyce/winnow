"""
Stage 2 scoring rules for the ``ecology-app`` reference example.

Real-project location
---------------------
In a production project registered with Winnow, these rules belong under::

    app/scoring/projects/ecology_app/
    ├── __init__.py
    ├── photo_evidence.py
    ├── sighting_detail.py
    └── track_clarity.py

Demonstrates both shared base-payload rules (``PhotoEvidenceRule`` targeting
``EcologyBasePayload``) and entity-specific rules (``SightingDetailRule``,
``TrackClarityRule``) whose compatibility with each entity's ``payload_schema``
is checked at construction time by ``EntityConfig.__post_init__``.
"""
from __future__ import annotations

from app.schemas.envelope import UserContext
from app.scoring.base import RuleResult, ScoringRule
from examples.ecology_app.schemas import (
    EcologyBasePayload,
    SightingPayload,
    TrackPayload,
)


class PhotoEvidenceRule(ScoringRule[EcologyBasePayload]):
    """
    Shared rule targeting ``EcologyBasePayload``.

    Applies to any entity type whose schema inherits from ``EcologyBasePayload``,
    while allowing each entity type to inject its own ``weight`` and
    ``target_photos`` threshold.
    """

    def __init__(self, *, weight: float, target_photos: int) -> None:
        if target_photos <= 0:
            raise ValueError("target_photos must be > 0")
        self._weight = weight
        self._target_photos = target_photos

    @property
    def name(self) -> str:
        return "photo_evidence"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[EcologyBasePayload]:
        return EcologyBasePayload

    def _evaluate(
        self,
        payload: EcologyBasePayload,
        context: UserContext,
    ) -> RuleResult:
        score = min(payload.photo_count / self._target_photos, 1.0)
        return RuleResult(
            rule_name=self.name,
            score=score,
            details=(
                f"photos={payload.photo_count}/{self._target_photos} "
                f"-> {score:.4f}"
            ),
        )


class SightingDetailRule(ScoringRule[SightingPayload]):
    """Entity-specific rule for ``sighting`` submissions."""

    def __init__(self, *, weight: float, ideal_duration_seconds: int) -> None:
        if ideal_duration_seconds <= 0:
            raise ValueError("ideal_duration_seconds must be > 0")
        self._weight = weight
        self._ideal_duration = ideal_duration_seconds

    @property
    def name(self) -> str:
        return "sighting_detail"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[SightingPayload]:
        return SightingPayload

    def _evaluate(
        self,
        payload: SightingPayload,
        context: UserContext,
    ) -> RuleResult:
        duration_factor = min(payload.duration_seconds / self._ideal_duration, 1.0)
        score = 0.5 * payload.self_confidence + 0.5 * duration_factor
        return RuleResult(
            rule_name=self.name,
            score=score,
            details=(
                f"self_confidence={payload.self_confidence:.2f}, "
                f"duration={payload.duration_seconds}s -> {score:.4f}"
            ),
        )


class TrackClarityRule(ScoringRule[TrackPayload]):
    """Entity-specific rule for ``track`` submissions."""

    def __init__(
        self,
        *,
        weight: float,
        scale_bonus: float,
        substrate_scores: dict[str, float],
    ) -> None:
        if not (0.0 <= scale_bonus <= 1.0):
            raise ValueError("scale_bonus must be in [0, 1]")
        self._weight = weight
        self._scale_bonus = scale_bonus
        self._substrate_scores = substrate_scores

    @property
    def name(self) -> str:
        return "track_clarity"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[TrackPayload]:
        return TrackPayload

    def _evaluate(
        self,
        payload: TrackPayload,
        context: UserContext,
    ) -> RuleResult:
        base = self._substrate_scores.get(payload.substrate, 0.5)
        bonus = self._scale_bonus if payload.scale_reference_visible else 0.0
        score = min(base + bonus, 1.0)
        return RuleResult(
            rule_name=self.name,
            score=score,
            details=(
                f"substrate={payload.substrate} ({base:.2f}), "
                f"scale_ref={payload.scale_reference_visible} -> {score:.4f}"
            ),
        )
