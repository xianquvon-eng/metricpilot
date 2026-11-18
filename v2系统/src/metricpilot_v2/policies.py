"""Business rules layered on top of calibrated point scores."""

from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from enum import StrEnum
from hashlib import sha256
import json
from pathlib import Path
from types import MappingProxyType

import yaml

from .config import UniqueKeyLoader, project_root, section
from .contracts import (
    BusinessImpact, ChangeDirection, MetricSpec, MonitorDirection, QualityStatus,
    enum_value, finite, nonempty, to_dict,
)
from .detectors.base import DetectionResult
from .errors import ContractError, ErrorCode


class Verdict(StrEnum):
    NORMAL = "normal"
    CANDIDATE = "candidate"
    SUPPRESSED = "suppressed"
    UNKNOWN = "unknown"
    NON_TRADING = "non_trading"


class Impact(StrEnum):
    FAVORABLE = "favorable"
    ADVERSE = "adverse"
    NEUTRAL = "neutral"


class VolumeSource(StrEnum):
    BASELINE = "baseline"
    DENOMINATOR = "denominator"


class ConfirmationMode(StrEnum):
    FREQUENCY = "frequency"
    ELAPSED = "elapsed"


class GapAction(StrEnum):
    PAUSE = "pause"
    RESET_PENDING = "reset_pending"


def _nonnegative(value, key, *, optional=False):
    finite(value, key, optional=optional)
    if value is not None and value < 0:
        raise ContractError(ErrorCode.INVALID_CONFIG, key, "expected a nonnegative threshold")


@dataclass(frozen=True, slots=True)
class VolumeFloor:
    source: VolumeSource
    minimum: float

    def __post_init__(self):
        object.__setattr__(self, "source", enum_value(VolumeSource, self.source, "volume.source"))
        _nonnegative(self.minimum, "volume.minimum")


@dataclass(frozen=True, slots=True)
class InstantTrigger:
    minimum_score: float
    minimum_absolute_change: float = 0.0
    minimum_relative_change: float | None = None

    def __post_init__(self):
        _nonnegative(self.minimum_score, "instant.minimum_score")
        _nonnegative(self.minimum_absolute_change, "instant.minimum_absolute_change")
        _nonnegative(self.minimum_relative_change, "instant.minimum_relative_change", optional=True)


@dataclass(frozen=True, slots=True)
class AlertRule:
    minimum_absolute_change: float = 0.0
    minimum_relative_change: float | None = None
    volume: VolumeFloor | None = None
    instant: InstantTrigger | None = None

    def __post_init__(self):
        _nonnegative(self.minimum_absolute_change, "rule.minimum_absolute_change")
        _nonnegative(self.minimum_relative_change, "rule.minimum_relative_change", optional=True)
        if self.volume is not None and not isinstance(self.volume, VolumeFloor):
            raise ContractError(ErrorCode.INVALID_CONFIG, "rule.volume", "expected VolumeFloor")
        if self.instant is not None and not isinstance(self.instant, InstantTrigger):
            raise ContractError(ErrorCode.INVALID_CONFIG, "rule.instant", "expected InstantTrigger")


@dataclass(frozen=True, slots=True)
class Confirmation:
    mode: ConfirmationMode = ConfirmationMode.FREQUENCY
    min_candidates: int = 2
    window_observations: int = 3
    min_elapsed_hours: float = 24

    def __post_init__(self):
        object.__setattr__(self, "mode", enum_value(ConfirmationMode, self.mode, "confirmation.mode"))
        if type(self.min_candidates) is not int or type(self.window_observations) is not int or not (
            1 <= self.min_candidates <= self.window_observations
        ):
            raise ContractError(ErrorCode.INVALID_CONFIG, "confirmation", "expected 1 <= min_candidates <= window_observations")
        _nonnegative(self.min_elapsed_hours, "confirmation.min_elapsed_hours")
        if self.mode is ConfirmationMode.ELAPSED and self.min_elapsed_hours == 0:
            raise ContractError(ErrorCode.INVALID_CONFIG, "confirmation.min_elapsed_hours", "elapsed mode requires a positive time")


@dataclass(frozen=True, slots=True)
class Gaps:
    non_trading: GapAction = GapAction.PAUSE
    missing: GapAction = GapAction.PAUSE
    partial: GapAction = GapAction.PAUSE
    other_unscorable: GapAction = GapAction.RESET_PENDING

    def __post_init__(self):
        for entry in fields(self):
            name = entry.name
            object.__setattr__(self, name, enum_value(GapAction, getattr(self, name), f"gaps.{name}"))

    def action(self, status: QualityStatus) -> GapAction:
        if status is QualityStatus.NON_TRADING:
            return self.non_trading
        if status is QualityStatus.MISSING:
            return self.missing
        if status is QualityStatus.PARTIAL:
            return self.partial
        return self.other_unscorable


@dataclass(frozen=True, slots=True)
class AlertPolicy:
    rule: AlertRule = AlertRule()
    metric_rules: Mapping[str, AlertRule] = field(default_factory=dict)
    confirmation: Confirmation = Confirmation()
    gaps: Gaps = Gaps()
    recovery_observations: int = 2
    cooldown_hours: float = 0
    pending_timeout_hours: float | None = 120

    def __post_init__(self):
        for attr, cls in (("rule", AlertRule), ("confirmation", Confirmation), ("gaps", Gaps)):
            if not isinstance(getattr(self, attr), cls):
                raise ContractError(ErrorCode.INVALID_CONFIG, attr, f"expected {cls.__name__}")
        if not isinstance(self.metric_rules, Mapping):
            raise ContractError(ErrorCode.INVALID_CONFIG, "metric_rules", "expected a mapping")
        for metric_id, rule in self.metric_rules.items():
            nonempty(metric_id, "metric_rules")
            if not isinstance(rule, AlertRule):
                raise ContractError(ErrorCode.INVALID_CONFIG, metric_id, "expected an AlertRule")
        object.__setattr__(self, "metric_rules", MappingProxyType(dict(self.metric_rules)))
        if type(self.recovery_observations) is not int or self.recovery_observations < 1:
            raise ContractError(ErrorCode.INVALID_CONFIG, "recovery_observations", "expected a positive integer")
        _nonnegative(self.cooldown_hours, "cooldown_hours")
        _nonnegative(self.pending_timeout_hours, "pending_timeout_hours", optional=True)
        if self.pending_timeout_hours == 0:
            raise ContractError(ErrorCode.INVALID_CONFIG, "pending_timeout_hours", "expected a positive timeout or null")

    @property
    def version(self) -> str:
        return stable_id("alert-policy-v1", to_dict(self))


@dataclass(frozen=True, slots=True)
class RuleDecision:
    detection: DetectionResult
    verdict: Verdict
    direction: ChangeDirection | None
    impact: Impact | None
    direction_pass: bool | None = None
    magnitude_pass: bool | None = None
    volume_pass: bool | None = None
    immediate: bool = False
    reasons: tuple[str, ...] = ()


def stable_id(prefix, payload) -> str:
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False)
    return f"{prefix}:{sha256(encoded.encode()).hexdigest()}"


def evaluate_rule(detection: DetectionResult, metric: MetricSpec, rule: AlertRule) -> RuleDecision:
    """Evaluate configured gates while retaining native score and detector evidence."""
    result = detection.result
    if result.observation.metric_id != metric.metric_id or detection.monitor_direction != metric.monitor_direction:
        raise ContractError(ErrorCode.INVALID_RESULT, str(result.observation.key), "score and policy metric differ")
    quality = result.observation.quality
    if quality is QualityStatus.NON_TRADING:
        return RuleDecision(detection, Verdict.NON_TRADING, None, None, reasons=("non_trading",))
    if not result.valid or detection.candidate is None or detection.threshold is None:
        reason = result.reason or detection.calibration_reason or ErrorCode.INSUFFICIENT_CALIBRATION
        return RuleDecision(detection, Verdict.UNKNOWN, result.direction, None, reasons=(reason.value,))
    impact = _impact(result.direction, metric.business_impact)
    if result.score <= detection.threshold:
        return RuleDecision(detection, Verdict.NORMAL, result.direction, impact)

    direction = result.direction
    direction_pass = direction in (ChangeDirection.UP, ChangeDirection.DOWN) and (
        metric.monitor_direction is MonitorDirection.BOTH or direction.value == metric.monitor_direction.value
    )
    absolute = detection.evidence.signed_delta
    if absolute is None and result.baseline is not None:
        absolute = result.observation.value - result.baseline
    relative = detection.evidence.relative_delta
    magnitude_pass = _magnitude(absolute, relative, rule.minimum_absolute_change, rule.minimum_relative_change)
    volume_pass = _volume(detection, rule.volume)
    reasons = []
    if not direction_pass or not detection.candidate:
        reasons.append("direction_or_candidate_gate")
    if magnitude_pass is not True:
        reasons.append("magnitude_unavailable" if magnitude_pass is None else "below_magnitude_floor")
    if volume_pass is not True:
        reasons.append("volume_unavailable" if volume_pass is None else "below_volume_floor")
    if reasons:
        return RuleDecision(detection, Verdict.SUPPRESSED, direction, impact,
                            direction_pass, magnitude_pass, volume_pass, reasons=tuple(reasons))

    instant = rule.instant
    immediate = bool(instant and result.score >= instant.minimum_score and _magnitude(
        absolute, relative, instant.minimum_absolute_change, instant.minimum_relative_change,
    ) is True)
    return RuleDecision(detection, Verdict.CANDIDATE, direction, impact,
                        direction_pass, magnitude_pass, volume_pass, immediate)


def _impact(direction, business_impact):
    if direction is ChangeDirection.FLAT or business_impact is BusinessImpact.NEUTRAL:
        return Impact.NEUTRAL
    favorable = (direction is ChangeDirection.UP) == (business_impact is BusinessImpact.HIGHER_IS_BETTER)
    return Impact.FAVORABLE if favorable else Impact.ADVERSE


def _magnitude(absolute, relative, min_absolute, min_relative):
    if absolute is None or (min_relative is not None and relative is None):
        return None
    return abs(absolute) >= min_absolute and (min_relative is None or abs(relative) >= min_relative)


def _volume(detection, floor):
    if floor is None:
        return True
    if floor.source is VolumeSource.DENOMINATOR:
        value = detection.result.observation.denominator
    else:
        baseline = detection.result.baseline
        value = abs(baseline) if baseline is not None else None
    return value >= floor.minimum if value is not None else None


def load_alert_policy(path: str | Path, *, root: Path | None = None) -> AlertPolicy:
    base = Path(root).resolve() if root is not None else project_root()
    path = Path(path).resolve()
    if not path.is_relative_to(base):
        raise ContractError(ErrorCode.PATH_OUTSIDE_PROJECT, "alert_policy", "configuration must reside inside the v2 project")
    try:
        with path.open(encoding="utf-8") as stream:
            raw = yaml.load(stream, Loader=UniqueKeyLoader)
    except (OSError, yaml.YAMLError, UnicodeError) as exc:
        raise ContractError(ErrorCode.INVALID_CONFIG, str(path), f"cannot load YAML: {exc}") from exc
    values = _options(raw, AlertPolicy, "alert_policy")
    if "rule" in values:
        values["rule"] = _rule(values["rule"], "rule")
    if "metric_rules" in values:
        raw_rules = values["metric_rules"]
        if not isinstance(raw_rules, Mapping):
            raise ContractError(ErrorCode.INVALID_CONFIG, "metric_rules", "expected a mapping")
        values["metric_rules"] = {key: _rule(item, f"metric_rules.{key}") for key, item in raw_rules.items()}
    for key, cls in (("confirmation", Confirmation), ("gaps", Gaps)):
        if key in values:
            values[key] = cls(**_options(values[key], cls, key))
    return AlertPolicy(**values)


def _options(raw, cls, key, required=()):
    return section(raw, key, {entry.name for entry in fields(cls)}, set(required))


def _rule(raw, key):
    values = _options(raw, AlertRule, key)
    for name, cls, required in (
        ("volume", VolumeFloor, ("source", "minimum")),
        ("instant", InstantTrigger, ("minimum_score",)),
    ):
        if values.get(name) is not None:
            values[name] = cls(**_options(values[name], cls, f"{key}.{name}", required))
    return AlertRule(**values)
