"""Robust series ranking with fixed historical candidates and onset sensitivity."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isclose, isfinite
from statistics import median
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import ChangeDirection, Incident, aware
from .detectors.base import DetectionResult
from .errors import ContractError, ErrorCode
from .quality import day_start


Scope = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class DiagnosticWindow:
    reference_start: date
    reference_end: date
    estimated_start: date
    window_days: int
    shifts: tuple[int, ...] = (-1, 0, 1)
    minimum_reference_points: int = 3
    minimum_event_points: int = 2
    top_k: int = 3
    maximum_candidates: int | None = None

    def __post_init__(self):
        if any(type(day) is not date for day in (self.reference_start, self.reference_end, self.estimated_start)):
            raise ContractError(ErrorCode.INVALID_TIME, "diagnostic.window", "expected business dates")
        for field in ("window_days", "minimum_reference_points", "minimum_event_points", "top_k"):
            value = getattr(self, field)
            if type(value) is not int or value < 1:
                raise ContractError(ErrorCode.INVALID_CONFIG, f"diagnostic.{field}", "expected a positive integer")
        if self.minimum_event_points > self.window_days:
            raise ContractError(ErrorCode.INVALID_CONFIG, "diagnostic.minimum_event_points", "cannot exceed window length")
        limit = self.maximum_candidates
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ContractError(ErrorCode.INVALID_CONFIG, "diagnostic.maximum_candidates", "expected a positive integer or null")
        if (not isinstance(self.shifts, (tuple, list)) or any(type(shift) is not int for shift in self.shifts)
                or 0 not in self.shifts or len(set(self.shifts)) != len(self.shifts)):
            raise ContractError(ErrorCode.INVALID_CONFIG, "diagnostic.shifts", "use distinct integer offsets including zero")
        object.__setattr__(self, "shifts", tuple(sorted(self.shifts)))
        if not self.reference_start < self.reference_end <= self.estimated_start + timedelta(days=min(self.shifts)):
            raise ContractError(ErrorCode.INVALID_TIME, "diagnostic.window", "reference must precede all perturbed starts")


@dataclass(frozen=True, slots=True)
class RankedSignal:
    scope: Scope
    historical_points: int
    event_points: int
    signed_shift: float
    strength: float


@dataclass(frozen=True, slots=True)
class ShiftRanking:
    shift_days: int
    window_start: date
    window_end: date
    ranking: tuple[RankedSignal, ...]
    unavailable_scopes: tuple[Scope, ...]
    reason: str | None = None
    top_k_agreement: float | None = None


@dataclass(frozen=True, slots=True)
class DiagnosticReport:
    incident_id: str
    estimated_onset: date
    reference_cutoff: datetime
    evidence_cutoff: datetime
    retrospective: bool
    candidates: tuple[Scope, ...]
    rankings: tuple[ShiftRanking, ...]
    stable: bool | None
    status: str
    reason: str | None
    method: str = "median-signed-score-shift-v1"


def _signed(item: DetectionResult) -> float:
    score = item.result
    if score.direction is ChangeDirection.DOWN:
        return -score.score
    return score.score


def _points(scores, start, end, cutoff):
    newest = {}
    for item in scores:
        row = item.result
        business_date = item.evidence.business_date
        if not (start <= business_date < end and row.scored_at <= cutoff):
            continue
        previous = newest.get(row.observation.key)
        if previous is None or previous.result.scored_at < row.scored_at:
            newest[row.observation.key] = item
        elif previous.result.scored_at == row.scored_at and previous != item:
            raise ContractError(ErrorCode.DUPLICATE_KEY, str(row.observation.key), "conflicting diagnostic scores")
    grouped = defaultdict(list)
    for item in newest.values():
        if item.result.valid:
            grouped[item.result.observation.key[:3]].append(_signed(item))
    return grouped


def diagnose_onset(
    incident: Incident, scores: Iterable[DetectionResult], *, window: DiagnosticWindow,
    timezone: str, as_of: datetime | None = None,
) -> DiagnosticReport:
    """Re-rank the same historically eligible series at each declared onset shift."""
    if incident.first_reported_at is None:
        raise ContractError(ErrorCode.INVALID_RESULT, incident.incident_id, "diagnostics require a reported incident")
    cutoff = incident.first_reported_at if as_of is None else aware(as_of, "diagnostic.as_of")
    if cutoff < incident.first_reported_at:
        raise ContractError(ErrorCode.INVALID_TIME, incident.incident_id, "first report was not yet visible")
    try:
        zone = ZoneInfo(timezone)
    except (TypeError, ValueError, ZoneInfoNotFoundError) as exc:
        raise ContractError(ErrorCode.INVALID_TIME, "diagnostic.timezone", "unknown IANA timezone") from exc
    if window.estimated_start != incident.started_at.astimezone(zone).date():
        raise ContractError(ErrorCode.INVALID_TIME, "diagnostic.estimated_start", "expected the incident's estimated business day")

    eligible = []
    for item in scores:
        row = item.result
        if row.observation.dataset_id != incident.dataset_id or row.scored_at > cutoff:
            continue
        if item.evidence.business_date != row.observation.timestamp.astimezone(zone).date():
            raise ContractError(ErrorCode.INVALID_TIME, str(row.observation.key), "diagnostic timezone differs from the scoring business date")
        if (row.versions.config, row.versions.detector) != (incident.versions.config, incident.versions.detector):
            raise ContractError(ErrorCode.INVALID_RESULT, str(row.observation.key), "diagnostic scores must use the incident's config and detector")
        eligible.append(item)

    ref_cutoff = day_start(window.reference_end, zone)
    history = _points(eligible, window.reference_start, window.reference_end, ref_cutoff)
    candidates = sorted((scope for scope, values in history.items() if len(values) >= window.minimum_reference_points),
                        key=lambda scope: (-len(history[scope]), scope))[:window.maximum_candidates]
    rankings = tuple(_rank_shift(eligible, history, candidates, window, shift, cutoff, zone) for shift in window.shifts)
    base = next(result for result in rankings if result.shift_days == 0)
    rankings = tuple(_agreement(result, base, window.top_k) for result in rankings)

    if not candidates:
        stable, reason = None, "no_historically_eligible_candidates"
    elif len(rankings) < 2 or any(result.reason is not None for result in rankings):
        stable, reason = None, "insufficient_comparable_windows"
    elif any(len(result.ranking) > 1 and isclose(
            result.ranking[0].strength, result.ranking[1].strength, rel_tol=1e-9, abs_tol=1e-9,
    ) for result in rankings):
        stable, reason = False, "top_candidate_tied"
    elif any(result.ranking[0].scope != base.ranking[0].scope for result in rankings):
        stable, reason = False, "top_candidate_changes"
    elif any(isclose(result.ranking[0].strength, 0, abs_tol=1e-9) for result in rankings):
        stable, reason = False, "no_ranked_shift"
    elif any((result.ranking[0].signed_shift > 0) != (base.ranking[0].signed_shift > 0) for result in rankings):
        stable, reason = False, "top_candidate_direction_changes"
    else:
        stable, reason = True, None
    return DiagnosticReport(
        incident.incident_id, window.estimated_start, ref_cutoff, cutoff, cutoff > incident.first_reported_at,
        tuple(candidates), rankings, stable, "stable" if stable else "insufficient_evidence", reason,
    )


def _rank_shift(scores, history, candidates, window, shift, cutoff, zone):
    start = window.estimated_start + timedelta(days=shift)
    end = start + timedelta(days=window.window_days)
    if day_start(end, zone) > cutoff:
        return ShiftRanking(shift, start, end, (), tuple(candidates), "window_not_closed")
    measured = _points(scores, start, end, cutoff)
    ranked = []
    unavailable = []
    for scope in candidates:
        values = measured[scope]
        if len(values) < window.minimum_event_points:
            unavailable.append(scope)
            continue
        delta = median(values) - median(history[scope])
        if not isfinite(delta):
            unavailable.append(scope)
            continue
        ranked.append(RankedSignal(scope, len(history[scope]), len(values), delta, abs(delta)))
    ranked.sort(key=lambda entry: (-entry.strength, entry.scope))
    reason = "insufficient_event_points" if unavailable or not ranked else None
    return ShiftRanking(shift, start, end, tuple(ranked), tuple(unavailable), reason)


def _agreement(result, base, top_k):
    if result.reason is not None or base.reason is not None:
        return result
    left = {item.scope for item in base.ranking[:top_k]}
    right = {item.scope for item in result.ranking[:top_k]}
    return ShiftRanking(result.shift_days, result.window_start, result.window_end, result.ranking,
                        result.unavailable_scopes, result.reason, len(left & right) / len(left | right))
