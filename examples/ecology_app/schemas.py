"""
Stage 1 payload hierarchy for the ``ecology-app`` reference example.

Real-project location
---------------------
In a production project registered with Winnow, this file belongs at::

    app/schemas/projects/ecology_app.py

(generated automatically by ``uv run winnow project scaffold ecology-app
--entity-type sighting --entity-type track``).

Demonstrates Pydantic V2 payload inheritance: ``EcologyBasePayload`` holds
fields shared across every entity type, while ``SightingPayload`` and
``TrackPayload`` add entity-specific fields and Stage 1 constraints.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EcologyBasePayload(BaseModel):
    """Fields common to every observation submitted to ``ecology-app``."""

    model_config = ConfigDict(frozen=True)

    habitat: str = Field(
        min_length=1,
        max_length=100,
        description="Habitat label, e.g. 'forest', 'wetland', 'meadow'.",
    )
    photo_count: int = Field(
        ge=0,
        le=20,
        description="Number of supporting photos uploaded to the client.",
    )
    note: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional free-text field note from the observer.",
    )


class SightingPayload(EcologyBasePayload):
    """Stage 1 payload for a direct wildlife sighting (``entity_type='sighting'``)."""

    species_name: str = Field(
        min_length=1,
        max_length=120,
        description="Reported species name.",
    )
    duration_seconds: int = Field(
        gt=0,
        le=86_400,
        description="Observation duration in seconds.",
    )
    self_confidence: float = Field(
        ge=0.0,
        le=1.0,
        description="Observer's self-reported identification certainty ∈ [0, 1].",
    )


class TrackPayload(EcologyBasePayload):
    """Stage 1 payload for an animal track / footprint (``entity_type='track'``)."""

    track_length_cm: float = Field(
        gt=0.0,
        le=100.0,
        description="Measured length of the track in centimetres.",
    )
    substrate: Literal["mud", "snow", "sand", "soil"] = Field(
        description="Ground surface preserving the track.",
    )
    scale_reference_visible: bool = Field(
        description="True if a ruler or coin is visible next to the track in the photo.",
    )
