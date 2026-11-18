from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from metricpilot_v2.config import load_config
from metricpilot_v2.contracts import ChangeDirection, HistoryUpdate, Observation, QualityStatus, ScoreResult, Versions
from metricpilot_v2.detectors.base import BaselineEvidence, DetectionResult
from metricpilot_v2.errors import ErrorCode
from metricpilot_v2.quality import day_start, next_day_start


@pytest.fixture
def s5_inputs():
    config = load_config(Path(__file__).resolve().parents[1] / "configs/demo.yml")
    zone = ZoneInfo("Europe/London")

    def detection(offset, delta=0, *, since=date(2026, 1, 5), metric=None, baseline=100, entity="market_a",
                  quality=QualityStatus.OBSERVED, validity=True, calibrated=True, threshold=2,
                  scaled_score=None, delay=timedelta(0), arrival_delay=timedelta(0), revision_id=None, volume=None):
        metric = metric or config.metrics[0]
        day = since + timedelta(days=offset)
        timestamp = day_start(day, zone)
        available_at = next_day_start(day, zone) + arrival_delay
        value = baseline + delta
        value = value if quality in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO, QualityStatus.PARTIAL) else None
        row = Observation("demo", entity, metric.metric_id, timestamp, available_at, value, quality,
                          numerator=value * volume if value is not None and volume else None,
                          denominator=volume, revision_id=revision_id)
        valid = quality in (QualityStatus.OBSERVED, QualityStatus.TRUE_ZERO) and validity
        direction = ChangeDirection.FLAT if delta == 0 else (ChangeDirection.UP if delta > 0 else ChangeDirection.DOWN)
        score = scaled_score if scaled_score is not None else abs(delta) / 5
        result = ScoreResult(
            row, available_at + delay, Versions("fixture", "fixture", "seasonal-mad-v1", "fixture-quantile"),
            valid, score=score if valid else None, baseline=baseline if valid else None,
            direction=direction if valid else None, reason=None if valid else ErrorCode.INVALID_QUALITY,
        )
        candidate = None if not valid or not calibrated else (
            score > threshold and direction != ChangeDirection.FLAT and metric.monitor_direction in ("both", direction.value)
        )
        return DetectionResult(result, BaselineEvidence(day, day - timedelta(days=56),
                                                        signed_delta=delta if valid else None,
                                                        relative_delta=delta / abs(baseline) if baseline and valid else None),
                               metric.monitor_direction, HistoryUpdate.ALL_ELIGIBLE,
                               threshold if calibrated else None, candidate,
                               None if calibrated else ErrorCode.INSUFFICIENT_CALIBRATION)

    return config.metrics, detection
