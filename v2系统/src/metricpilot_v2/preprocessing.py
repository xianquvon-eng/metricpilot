"""Versioned identity transform for S3."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .contracts import Observation, QualityStatus, aware


@dataclass(frozen=True, slots=True)
class PreparedObservation:
    observation: Observation
    original_value: float | None
    transformed_value: float | None
    transform_version: str


def prepare_observations(rows: Iterable[Observation], as_of: datetime) -> tuple[PreparedObservation, ...]:
    """Apply a parameter-free identity transform to quality-eligible visible values."""
    cutoff = aware(as_of, "as_of")
    return tuple(
        PreparedObservation(
            row, row.value,
            row.value if row.quality in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO) else None,
            "identity-v1",
        )
        for row in rows if row.available_at <= cutoff
    )
